# Harness turn capability boundary

Part of [Harness turn](harness-turn.md).

The built-in runtime owns its context window and turn loop in process, while an
external harness CLI owns its own. `HarnessCapabilities` in
`base/api_contracts/agent_contract.py` is the one declaration of what an adapter
supports; admission, slash-command exposure and SDK help all read the same facts.

- `can_attach` is true for `meiva` and false for the external CLIs;
  `meiva.self.attach` is refused at call time and hidden from `meiva.help()` by
  the capability fact. `can_compact` is still declared the same way, but only
  `meiva.self.compact` (native-only, with an external refusal pointing at
  `/compact`) and its help visibility read it. The composer `/compact` command
  is offered to every harness: native expands its prompt, external runs the
  resident session's compaction as a queued row. The context meter reads the
  live snapshot's `context_usage` for every harness rather than a capability
  boolean; those leftover capability booleans are removed in a follow-up.
- `can_fork` is true for every harness (`meiva`, `claude_code`, `codex` and
  `antigravity`; [how](../../../base/lm/harness/docs/fork.md)). A fork keeps its
  source's harness, and an external CLI source's clone must run on its own
  machine because the CLI session is a local file. Antigravity forks through ACP
  `session/fork` on `agy` 1.5.23 or later.
- A harness switch, running self-restart and quota fallback keep the agent UUID,
  workspace and session records. A switch shares no conversation; the successor
  receives the handoff letter and mechanical note. Running self-restart is distinct
  from operator lifecycle control.
- `meiva.help(meiva.self)` exposes read-only identity constants (`AGENT_ID`,
  `MACHINE_SPEC`, `MachineSpec`) once the built-in self actions are hidden.

A cancelled turn keeps its message in the window, so the next turn re-submits it.
`LAUNCHABLE_HARNESSES` gates a wake before any of this runs.
