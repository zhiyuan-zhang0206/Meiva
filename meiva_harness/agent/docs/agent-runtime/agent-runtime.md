# Agent Runtime

The Agent Host on each machine runs its local agents. Agent identity, config, model state and checkpoint threads stay separate;
an idle agent has no running task. There is one runtime architecture and no
per-agent process launcher or runner-mode selector.

The host supplies claimed inbox input and stop frames to a private Meiva Harness
process. The session accepts one numbered invocation at a time and
exposes its outcome to a single update reader. Its reconciliation phase reuses
the same result when the caller repeats a request. The graph pulls newly
claimed rows at the same boundaries between model and tool steps, preserving
original row and attempt identities. Only the host applies lifecycle commands
and releases the agent. A warm wake seeds the reconstruction cache with an
exact checkpoint cut and reads current state through the same saver.

Meiva Harness sessions share one compiled graph and the logical
`meiva_harness/agent/runtime/meiva_harness/sqlite_saver.py` saver. Final checkpoint writes,
pending writes and exact verdicts share one checkpoint write transaction. The host lazily loads these
dependencies for Meiva Harness work. The External path continues through its bridge.
Meiva Harness shell sessions are owned by the shell service and survive the end of a
foreground admission.

Provider 429s are absorbed by the
exponential-backoff retry (`meiva_harness/lm/call.py`, `meiva_harness/agent/graph/llm/_retry.py`).

## Responsibilities

- `meiva_harness/agent/graph/llm/node.py` streams model inference with retry and cancellation.
- `meiva_harness/agent/graph/exec/node.py` runs `execute_code` in a disposable subprocess with an
  owned POSIX process group. Cleanup reaps its child and
  drains its invocation-owned output pipe to EOF under a finite tail budget.
- Persistent shell sessions are held by the machine's `pty-sessions` service and
  survive normal agent restart.

## Related contracts

- [Agent Graph (LangGraph Execution Graph)](../../graph/docs/graph.md) — graph topology and hooks
- [Agent State](../state.md) — state and checkpoints
- [Agent Lifecycle](../lifecycle.md) — Meiva Harness restart, terminate and resurrection
- [Agent Context (DI Container)](../../graph/docs/context.md) — per-turn dependency injection
- [Tool Calls & Code Execution](../../graph/docs/tool-calls.md) — isolated code execution

Checkpoint test evidence: [Checkpoint and maintenance test evidence](../../../../meiva_meta_harness/docs/services/agent_runner_side/checkpoint-test-evidence.md).
