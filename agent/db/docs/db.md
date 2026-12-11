# Database Layer

## What it is

`agent/db/__init__.py` implements kernel SQL for inbound claims and checkpoint
reconciliation. The agent host owns the workload and control pools; the
LangGraph saver shares the workload pool. Idle agents do not own connections
or a blocked graph invocation.

## Core Responsibilities

- **Durable queue**: `inbound_messages` holds work and native lifecycle commands.
  Claim dispatch handles chat, summaries, compaction, heartbeat, cancel,
  terminate, restart, resurrection and identity markers. Restarts are observed
  by the successor admission.
- **Ownership**: claim locks metadata before inbound rows and validates the
  admitted generation, owner and lease. A stale or missing owner cannot claim
  another incarnation's work.
- **Foreground steering reservation**: a batch of steerable inbounds (`chat`,
  `system_note`, or `heartbeat`) reserved by an external harness stays pending
  with a pickup timestamp. Ordinary claim and lifecycle supersession
  exclude those rows. Provider acknowledgement commits the batch's timeline
  items and consumes the reservation together. A definite rejection clears the
  timestamps. Recovery retires unresolved reservations with timeline notes
  reporting uncertainty.
- **Checkpoint reconciliation** uses exact row and attempt verdicts for
  [Hosted Native](../../../services/docs/agent_runner_side/checkpoint-writes.md#hosted-native-invocation).
  External harness delivery uses its own durable record. The standalone
  graph keeps its existing settlement path under the owner lock.
- **Interrupt attribution** uses a durable Native stop ticket. The Gateway
  records the trusted command and its admission target with the interrupt
  note and optional chat. The Host reserves a ticket under the original
  writer lock and fixes the lease, generation, turn, scope, and deadline.
  The graph confirms which operation actually stopped and the saver seals
  its receipt. A reply that outlives its target is closed as target gone,
  and the next admission fences tickets for the previous target. The
  lifecycle dispatcher applies restart and terminate in its existing order.
  `pending_interrupt_reason` serves the standalone and external watchers.
- **Wake delivery**: queue writers publish a Redis wake after durable insertion.
  The host subscription handles delivery; its durable scan recovers missed
  publishes. Redis is a notification channel, not the queue authority.
- **Provenance compatibility**: kernel writers leave optional gateway credential
  evidence NULL when no gateway credential boundary was traversed.

## Entry Points

- `agent/db/__init__.py:claim_inbound_batch` — acquires the pool and row locks with bounded
  waits: the pool's own acquire timeout, capped at `CLAIM_ACQUIRE_TIMEOUT_CAP_S`. A PostgreSQL
  lock timeout rolls back and releases the connection before retrying with backoff. Two short waits
  allow a holder to finish after the first deadline and bound persistent contention to three
  attempts. Native inbox
  and external control claims both use this policy. An exhausted budget raises the original
  database error with the pending rows still available for a later wake.
- `agent/db/__init__.py:LoggingConnectionPool` — the host's pool class. It times every borrow and logs
  a borrow at least `slow_acquire_warn_seconds` slow (a constructor value that
  `services/agent_runner/agent_host/pools.py` reads from settings) or one that times out.
- `agent/db/__init__.py:has_pending_interrupt` — read-only interrupt detection.
- `services/agent_runner/agent_host/daemon.py` — shared pool, checkpointer and wake lifecycle.
- `services/agent_runner/agent_host/host.py` — per-agent admission and checkpoint settlement.

## Key Dependencies

- [Agent Graph (LangGraph Execution Graph)](../../graph/docs/graph.md) — claim dispatch and graph execution
- [Lifecycle Settlement](lifecycle-recovery.md) — completion evidence
- [Agent Runtime Ownership](../../ownership/README.md) — incarnation ownership

## Notes

An owned restart or terminate stays claimed until durable application and
observed completion, or explicit terminal failure/supersession. Accepted is
not completed. The fixed command target remains an audit fact after force
supersession; later commands and chat stay pending.

Older binaries with unconditional SQL still require a verified shutdown
barrier before upgrade. New ownership columns alone cannot fence old code.
