# Agent State Checkpoint Storage

How `BaseAgentState` and dynamically merged `AgentState` channels cross the Meiva Harness SQLite checkpoint store and `JsonPlusSerializer`. Channel definitions and feature state merging live in [Agent State](state.md).

## Entry Points

- `agent/state.py:checkpoint_msgpack_allowlist()` — checkpoint serde allowlist (framework saver + eval driver)
- `agent/runtime/meiva_harness/checkpoint_messages.py` — delta message materialization for plain Meiva Harness checkpoint readers
- `agent/runtime/meiva_harness/sqlite_checkpoint.py` / `sqlite_saver.py` — Meiva Harness checkpoint store and saver

## Checkpoint Compatibility and Serde Rules

- **Checkpoint compatibility**: nesting changes channel keys from flat (e.g., `compact_version`) to `compact` / `memory`. Old thread checkpoints lacking the new channel keys → LangGraph resume reads defaults (`from_checkpoint(MISSING)`), old flat keys are ignored (no error, no crash) — effect is that first resume resets compact/memory counters to default (self-healing, no message loss), message history and feature channels preserved as-is.
- **Delta message reads**: `agent/runtime/meiva_harness/checkpoint_messages.py` materializes the
  `messages` channel for plain readers of a Meiva Harness SQLite checkpoint. An absent channel
  replays stored writes from the nearest snapshot by folding them with plain `add_messages`;
  a stored `_DeltaSnapshot` unwraps to its message list. The append-only message guard
  (`guarded_delta_reducer` / `guarded_add_messages` in `agent/messages/guard.py`) runs at
  write time, not in this read-side materialization. LangGraph resumes the graph with the
  saver's own `get_delta_channel_history` path, and the strict reader rejects a missing
  checkpoint blob. The former `delta_read_compat` reconstruction log event is retired with
  the read-compat layer.
- **Checkpoint msgpack allowlist**: nested sub-states (`AttachState` / `AttachEntry` / `CompactState` / `MemoryState` / `ContextReset` / `CapabilitiesState`) serialize into checkpoints as pydantic-v2 ext objects carrying `(module, name)`. LangGraph's `JsonPlusSerializer` only deserializes types on its explicit allowlist; without one it warns on **every** checkpoint load ("Deserializing unregistered type agent.state.*" — once per type per process start), and a future langgraph blocks them outright. The Meiva Harness savers pass `STATIC_CHECKPOINT_MSGPACK_TYPES` (`base/agents/history/checkpoint_serde.py`); `build_checkpoint_serde` adds each declared feature state class (a feature field holding a BaseModel instance crosses the checkpointer as that class). New nested sub-states must be added to the allowlist or they degrade to raw dicts on load.

Parent: [Agent](agent.md).
