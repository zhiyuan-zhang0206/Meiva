# Node lifecycle events

`meiva_harness/agent/graph/node_log/` wraps every graph node with one `node_lifecycle`
context that logs `node_enter` and `node_exit` for death observability. All outcomes log at INFO (node transitions are lifecycle flow, never WARNING; fatal
turns surface as a failed turn in the timeline).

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
