# Harness turn capability boundary

Part of [Harness turn](harness-turn.md).

The built-in runtime owns its context window and turn loop in process, while an
external harness CLI owns its own. `HarnessAdapterFacts` in
`base/api_contracts/agent_contract.py` names the adapter kind (`built_in` or
`external_cli`); admission and SDK help read that fact, not a
capability table.

- `meiva.self.attach` and `meiva.self.compact` belong to the built-in Meiva Harness: an
  external CLI has its own read tools and owns its context, so its `meiva.help()` hides
  both members and the calls are refused. That visibility is derived from the adapter kind;
  a tool process of an external CLI, which binds no context, is known by the Host SDK
  socket in its environment.
- Every harness offers the same agent-level operations: `/compact` (the Meiva Harness
  expands its prompt, external runs the resident session's compaction as a
  queued row) and the context meter (the live snapshot's `context_usage` for
  every harness). `meiva.self.compact(summary)` accepts a caller-authored
  summary only on the built-in harness; on an external harness it raises a
  clear error pointing at `/compact`, because the external CLI owns its context.
- Spawning creates a fresh agent with its own history.
- A harness switch and running self-restart keep the agent UUID,
  workspace and session records. A switch shares no conversation; the successor
  receives the handoff letter and mechanical note. Running self-restart is distinct
  from user lifecycle control.
- `meiva.help(meiva.self)` hides `meiva.self.attach` and `meiva.self.compact` on an
  external harness and exposes read-only identity constants (`AGENT_ID`, `MACHINE_SPEC`,
  `MachineSpec`).

A cancelled turn keeps its message in the window, so the next turn re-submits it.
`LAUNCHABLE_HARNESSES` gates a wake before any of this runs.
