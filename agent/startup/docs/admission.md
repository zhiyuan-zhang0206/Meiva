# Hosted Runtime Admission

`agent/ownership/hosted.py:admit_hosted_runtime()` locks the local agent's runnable
placement before writing the host boot as `runtime_owner` and keeping or minting
the `runtime_generation`. A transferred placement requires a committed, ready,
launched result for the current agent, machine and revision. The host checks the
matching local ready marker under the same per-agent lock used by the transfer
runner and holds that lock through admission commit. It reads that marker and
verifies sampled provider files before acquiring PostgreSQL locks. The
transaction validates placement and the sampled provider epoch and binding.
After the stream and audit writes, admission compares the provider file
device, inode, size and modification time immediately before commit. A changed
stamp rolls back activation and triggers a fresh preflight within the admission
retry budget. An independent provider can still write after the last check.
Lock contention leaves the
inbound for the next durable wake scan. Admission marks a turn running before it
starts, so a subsequent transfer must wait for an eligible placement or drain the
source host before sealing. Agents on the pre-transfer schema use their original
placement fields.
The context carries that admitted identity through the entire turn. A terminal
status, another home machine or an open circuit breaker cannot
be bypassed by a delayed wake. A host that is exiting refuses new turns in process
(`TurnScheduler.stop_admission`), not in this UPDATE.

Ownership survives normal idle and runtime-cache eviction. Settlement matches the
original incarnation, so a late turn cannot rewrite a replacement's state.

Restart and terminate are durable inbounds. Native claim returns to END, the
host flushes the final checkpoint, then applies the accepted lifecycle command.
Admission reads no deployment-wide state: the agent's own row decides it, so a
restart's continuation is admitted by the same rule as any other wake.
Single-flight remains held through the original continuation and settlement.
Restart releases the incarnation for the next admission; terminate leaves the
agent identity terminal. There is no child-process admission, OS launch budget,
canonical per-agent process record or `/exited` callback.

A force terminate writes `terminated` itself and asks the host to cancel the running
turn; acceptance means the interruption was enqueued, not that an uncooperative turn
has finished. The exec child dies with its host (control pipe EOF) or with its turn.

Related: [Agent Runtime Ownership](../../ownership/README.md), [Agent Lifecycle](../../docs/lifecycle.md), and
[Agent-host graceful exit](../../../services/agent_runner/agent_host/lifecycle/docs/graceful-exit.md).
