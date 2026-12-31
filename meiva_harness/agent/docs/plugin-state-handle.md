# Feature State Handle and the Exec Slot

A feature's state is touched from two processes, so `PluginStateHandle` (`meiva_harness/agent/state.py`) has two sides.

- **Host side (graph hooks).** A hook runs in the agent host and is handed the graph `state`. `handle.view(state)` builds the typed snapshot from it (`model_construct`: the graph already validated it, nothing is revalidated or copied, so a declared `messages` channel costs nothing), and `handle.delta({...})` maps feature-local fields to the prefixed update dict the hook returns for LangGraph's reducer. Both are pure; neither names the SDK.
- **Exec side (SDK functions in the exec child).** `handle.read()` / `handle.update()` work on the exec turn's slot. The exec child binds `meiva.state` (the snapshot, validated from the request envelope) and `meiva.state_update` (the accumulated raw delta); the child returns the delta in its result envelope. The exec node checks ordinary field values against the declared state schema before passing them to reducers. Attachment registrations, message deltas and turn-end declarations use their own validation rules.

The slot exists only in that child. Anywhere else (the host included) reading `meiva.state` or `meiva.state_update` raises `PluginStateOutsideTurnError`, an `AttributeError`, never a None; assigning `meiva.state = None` is a `TypeError`. `process_context.in_exec_turn()` (`meiva/sdk_surface/context/process/process_context.py`, which owns the slots behind `meiva.state` / `meiva.state_update` / `meiva.context`) is the explicit question the SDK's own call sites ask (the cwd-aware wraps), and `meiva_harness.agent.state.compact_version()` is the exec-side read of the built-in compaction counter. Nothing resets the slot in the child: it is discarded with the process.

Give a state field a value that stores directly as JSON (a set is fine too), or the framework's messages. A model instance is not on the checkpoint allowlist and would be read back as a dict.

A hook module imports no `meiva` (a rule since the 2026-10-04 decision): `meiva_harness/agent/hooks/`, a feature's `agent_runtime.py` face and any module defining a `Hook` subclass. SDK-touching code a face needs (a prompt section, a state default) lives in a sibling module such as meiva_code's `_state.py` and `_prompt_sections.py`. Rationale and rejected alternatives: [decision](../../../docs/decisions/agents/graph/2026-10-04-hooks-operate-on-graph-state.md).

Parent: [state](state.md).
