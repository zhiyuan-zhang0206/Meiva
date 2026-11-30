# Agent Runtime

One `services.agent_runner.agent_host.daemon` runs each machine's local agents as asyncio
tasks. Agent identity, config, model state and checkpoint threads stay separate;
an idle agent has no running task. There is one runtime architecture and no
per-agent process launcher or runner-mode selector.

The host leases the agent and supplies fenced inbox and stop operations to a
private Native session. The session accepts one numbered invocation at a time and
exposes its outcome to a single update reader. Its reconciliation phase reuses
the same result when the caller repeats a request. The graph pulls newly
claimed rows at the same boundaries between model and tool steps, preserving
original row and attempt identities. Only the host applies lifecycle commands
and releases the agent. A warm wake seeds the reconstruction cache with an
exact checkpoint cut and reads current state through the same fenced saver.

Native sessions share one compiled graph and the logical
`agent/runtime/native/checkpoint.py` saver. Each cursor leases its own pool
connection. Final checkpoint writes, pending writes and exact verdicts share
the saver's fenced transaction. The N-step wrapper in `agent/startup/__init__.py`
serializes writes and flushes for the same thread. The host lazily loads these
dependencies for Native work. The External path continues through its bridge.
Native shell sessions are owned by the shell service and survive the end of a
foreground admission.

Host admission capacity and warm-cache policy are described in
[Hosted Admission and Cache Policy](host-policy.md).

Database clients are independently bounded by `MEIVA_HOST_DB_POOL_MAX_SIZE`
(64 workload/checkpoint connections) and `MEIVA_HOST_CONTROL_POOL_MAX_SIZE`
(8 ownership/lifecycle/scan connections). Each pool opens one initial connection
and grows on demand. Across hosts, budget the sum of both pool maxima plus other
clients below PgBouncer's client limit. For example, six hosts at these defaults
budget 432 clients, leaving 68 of a 500-client pooler for other consumers; adding
hosts or per-process clients requires revisiting that allocation. This arithmetic
is a connection budget, not a throughput benchmark. With direct PostgreSQL URLs,
the same clients consume server connections instead of pooled capacity.

The control pool reserves client connections only: both pools use the same role
and share PgBouncer's backend capacity. Transaction pooling releases a backend
between transactions; a client connection is not a dedicated PostgreSQL backend.
Provider rate limits do not scale with the admission limit; the application
applies no LLM concurrency cap, and provider 429s are absorbed by the
exponential-backoff retry (`base/lm/call.py`, `agent/graph/llm/_retry.py`).

The graph is the eight-node self-loop `after_init -> init_context -> claim ->
before_llm -> llm -> before_exec -> exec -> after_exec`. Claim returns to init
context for compaction and to END for idle or lifecycle control. Routing uses
`Command(goto=...)`; plugins extend the hook containers.

## Responsibilities

- `services/agent_runner/agent_host/dispatcher.py` multiplexes Redis wake events and preserves
  single-flight per agent; durable pending work
  supplies the backstop when a pub/sub event is missed.
- `services/agent_runner/agent_host/host.py` admits the exact runtime incarnation, binds
  per-agent context/config, reuses model state, drives graph invocations, flushes
  checkpoints and settles lifecycle state before releasing the turn.
  Its durable scan also wakes expired or released foreign hosted owners with
  no inbound work, including quiet idle agents. Normal admission fences remain;
  a halted empty-inbox claim returns idle without a model call. Unowned intent
  and crash-marked rows stay outside this ownership-recovery scan.
- Expected fatal-turn Errors are prepared once with the halted checkpoint, but
  their retry instructions are published only after the exact incarnation's
  fatal cutoff and idling settlement commit. The invocation publisher has
  already drained; the settlement owner awaits the same EventBus's bounded
  publication without restarting it. An unproven cutoff or settlement withholds
  the retry instructions and logs the failure. A transport failure remains
  best-effort and observable; cancellation propagates. A repeated close does
  not publish the same prepared reports again. Old claimed work is consumed,
  never replayed; fresh user or peer chat remains subject to the existing gate.
- `services/agent_runner/agent_host/daemon.py` joins background tasks, drains scheduled turns,
  stops ownership renewal, then releases settled ownership before closing pools.
  A background failure, including plugin-triggered `KeyboardInterrupt`, cannot
  skip the remaining cleanup stages and is propagated after cleanup.
- `agent/ownership/hosted.py` can replace a local owner before its lease expires
  only when the same locked row proves its exact host process has exited and
  its managed resource set is empty and unfrozen. A living host, another machine,
  unknown process identity or unclosed resources retain the admission fences.
  A legacy NULL-resource row has no stored process to prove: it waits for its
  lease to expire like any other row of a host that cannot be proven gone.
- `services/agent_runner/agent_host/db_recovery.py` retains the original turn during a database
  or checkpoint failure. A 5s exact-owner probe precedes repair stages with
  independent 30s budgets: flush retained checkpoint writes, reconcile claimed
  inputs, revalidate ownership, repair tool state, and validate ownership again. Retry logs identify
  the failed phase, exception type, SQLSTATE and elapsed time. This repairs the
  agent's checkpoint/inbound consistency; it does not mean PostgreSQL crashed.
- `services/agent_runner/agent_host/recovery/interrupt.py` checks external cancel/terminate
  intent during backoff, advancing one retry without claiming the command or
  interrupting a write. At most one optional query runs per control pool; other
  observers skip that check, preserving capacity for ownership and lifecycle.
  Queries spend the existing backoff budget and create no background tasks.
  Persistent checkpoint unavailability still prevents a completed durable pause.
- `agent/graph/llm/node.py` streams model inference with retry and cancellation.
- `agent/graph/exec/node.py` runs `execute_code` in a disposable subprocess with an
  owned POSIX process group. Cleanup reaps its child and
  drains its invocation-owned output pipe to EOF under a finite tail budget.
- Persistent shell sessions are held by the machine's `pty-sessions` service and
  survive normal agent restart and cluster pause. `meiva stop` and `meiva restart`
  close them.

## Related contracts

- [Agent Graph (LangGraph Execution Graph)](../../graph/docs/graph.md) — graph topology and hooks
- [Agent State](../state.md) — state and checkpoints
- [Agent Turn Loop](../loop.md) — turn scheduling
- [Agent Lifecycle](../lifecycle.md) — native restart, terminate and resurrection
- [Agent Context (DI Container)](../../graph/docs/context.md) — per-turn dependency injection
- [Tool Calls & Code Execution](../../graph/docs/tool-calls.md) — isolated code execution

Agents are allocated through `POST /api/keyed/v1/agents`; the gateway commits their row
and work, then the home runner wakes its agent host. No agent Python process is
started directly.

Checkpoint test evidence: [Checkpoint and maintenance test evidence](../../../services/docs/agent_runner_side/checkpoint-test-evidence.md).
