# Harness turn capability boundary

Part of [Harness turn](harness-turn.md).

Because an external harness CLI owns its context window and turn loop, native
context/lifecycle mutations are native (`Harness.MEIVA`) only:

- **`compact` and `meiva.self.attach` are native-only**; `fork` works on `meiva`, `claude_code` and `codex` ([how](../../../base/lm/harness/docs/fork.md)):
  - `POST /api/agents/{id}/compact` rejects external harnesses with HTTP 400 (guarded in `claim` dispatch); the web UI hides `Compact` (and omits `/compact` from slash autocomplete) for external harnesses. `fork` (`fork_from`) of an `antigravity` source, across harnesses, or across machines is refused with `ForkHarnessMismatch`.
  - `POST /api/agents/{id}/restart` is supported on `idling` external-harness agents and for bidirectional harness switching on `idling`/`terminated` agents (requiring a non-empty `message`, which is the only handoff: a switch shares no conversation); a running agent is answered 409. The Web UI `Restart` action restarts on the same harness and never switches.
  - On every harness, run `meiva agents restart <id> --source agent:<id> --at-turn-end --message <reason>`, then end the turn after acceptance.
  - `harness_sdk_expand_section` and `meiva.help(meiva.self)` expose read-only identity constants (`AGENT_ID`, `MACHINE_SPEC`, `MachineSpec`).

A cancelled turn keeps its message in the window, so the next turn re-submits it. `LAUNCHABLE_HARNESSES` gates a wake before any of this runs.
