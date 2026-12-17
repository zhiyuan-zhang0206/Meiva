# Node lifecycle events

`agent/graph/node_log/` wraps every graph node with one `node_lifecycle`
context that logs `node_enter` and `node_exit` for death observability. All outcomes log at INFO (user
ruling 2026-08-04: node transitions are lifecycle flow, never WARNING; fatal
turns surface via the host's `turn_unreadable` ERROR line).

`node_enter` carries the node name and the current `msg_count`. Normal and
cancelled exits buffer per agent and flush as one `node_exit` event at the turn
boundary (claim) or at the safety cap; an exception exits immediately, with
`logger.opt(exception=True)` inside the `except` block so the record carries the
traceback while the exception is still active (the sink injects the traceback
fields). The `BaseException` catch is why `SystemExit` / `KeyboardInterrupt`
also write an exit record; every path re-raises. Every `node_exit` record names its owning
agent explicitly — the process-wide log binding is the no-agent `-` sentinel
since the explicit-ownership change — because the Inspector activity projection
keys node durations by the record's `agent_id` and drops unattributed records.

Normal and cancelled node exits accumulate per agent and flush as one aggregated node_exit event at the turn boundary; an exception exit emits immediately at INFO with its live traceback; every path re-raises. A full buffer flushes at the cap, so a skipped flush path cannot grow it without bound.

Every node_exit record carries its owning agent's id, passed explicitly at the emit site: the process-wide log binding is the no-agent sentinel, and agent-keyed consumers (the Inspector activity projection) drop records without it.

## Stall probe

`stall_guard` arms a one-shot diagnostic when a node body outlasts the threshold the node
passes as `StallConfig` (read from `agent.node_stall_dump_seconds` of the turn's frozen agent
configuration; `thread_dump_stagger_s` is the 2s stagger, a tuning default). Whether a body
gets a probe, and when each half fires, is `stall_probe` in `_plan.py`, a strict function of the
node name and the config; the shell in `_stall.py` arms faulthandler and the loop timer. The
probe: faulthandler dumps every thread's frames, and a
loop timer dumps every asyncio task's full await chain — `render_task_dump`
walks `cr_await` / `ag_await` past the `get_stack()` frame to the leaf awaited
line, which a thread dump cannot show. It fires at the threshold and faulthandler
2s later (different threads on one stderr; together they interleave garbage),
targeting `sys.__stderr__`'s real descriptor — a process without one skips the
dump rather than crash. 0 (the production default) is a no-op, the claim node
is exempt (it parks in the idle wait for hours), and nodes run one at a time, so
the one global timer never collides.

The stall dump arms only above a positive threshold and never for an exempt node; the task dump fires at the threshold, faulthandler 2s later, and both are disarmed on the way out. Dumps target the interpreter's original stderr descriptor (a process without one skips the dump), and the task dump renders each task's full await chain down to the leaf awaited line.

The probe's tests run `stall_guard` in a child process with small thresholds and read the child's
stderr, so the real faulthandler timer and the real descriptor are exercised, including a leaked
`redirect_stderr` and the disarm on a normal or failing exit.
