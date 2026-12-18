# Graph child process boundary

The compiled graph binds one immutable `ExecHostProcess` through a required
`ExecProcess.run` operation. Each invocation supplies its own context, state,
overlay and cancellation event. The node captures overlay before
subscribing to durable interrupts and retains shield timeout, cancellation
attribution and payload validation. The operation returns the existing result
sum and raw envelope; unknown SDK tally remains absent, while an empty tally
remains an explicit zero. It does not own attachment formatting or graph state
reducers.

The real operation is synchronous until it returns the backend awaitable: inner
execution limits are read before the outer shield timeout. State serialization
and those reads occur without suspension; serialization now precedes the inner
reads. No live configuration is frozen at graph construction; the only values handed in then
are the process's `ParentFacts` and the generator the envelope identities are drawn from.

The production adapter submits to the [Execution Host](../../../../meiva_exec/README.md). It is a
frozen value holding the `ParentFacts` of this process (environment, cwd, node, the host SDK
socket), the `random.Random` it draws each call's unit, request and result identities from
(`req-<uuid>.json`, `res-<uuid>.json`; the root builds a cryptographically secure one, a test a
seeded one), and the agent's `ExecRunner` (`meiva_exec.supervisor.AgentExecLink`), which the
host attaches per agent with the registrar that registers each child for the host SDK.
`run_on_exec_host` (`_exec_host.py`) prunes the agent's stale result files against its context's
clock (`protocol.prune_stale`), writes the request envelope and submits one `run`; the
Execution Host spawns `agent.execution.child`, streams its output and supervises its process
group. The submitter then decodes the result envelope, maps it with `result_from_payload`, and
deletes the request and result files. A test that must change what the child inherits
constructs the adapter with its own `ParentFacts` (a changed copy of
`live_parent_facts()` from `tests/process_inputs.py`) on a real Execution Host
(`tests/exec_host.py`); none subclasses the adapter or patches the environment. Graph tests can supply scripted
sum/envelope outcomes without replacing interruption, payload validation, elapsed
measurement or reducer commits. A feature's base messages channel still requires
its real registry declaration; a scripted result cannot bypass that validation.

The process operation does not enter the shared context schema or public SDK.
No arbitrary writer, attachment builder or bootstrap callback belongs to it.

Cancellation tests keep graph dispatch and the frontend cancellation event while
supplying a cancelled child outcome. A turn without an inbound queue
(`ops_pool=None`) runs its exec uninterruptibly, so tests that do not interrupt
do not replace the durable-interrupt subscription; the one that does inserts a
real pending row. The outer-timeout test uses a cancellable future to model a
framework wait that the inner execution timeout missed; the turn's `AgentSlices`
supplies the short outer deadline. The scripted process keeps no call record: a
test that needs to know what reached the process lets the outcome report it, so
the assertion reads the committed tool result.

## SDK write replay

The graph derives an execution identity from the checkpointed assistant
message, its tool call and the agent ID. The launch passes that identity
through the request envelope. The child derives a distinct operation UID for
each keyed SDK write in execution order. Replaying that execution with the
same writes in the same order yields the same UIDs, even in a different child.
The SDK reuses each UID during transport retries and the existing receipts
recover accepted writes. A separate tool call, or a standalone Python
invocation outside a replayable execution, starts a new operation. Replay
requires deterministic write order.

Parent: [Tool Execution — Fault-Isolated Code Execution](exec.md).
