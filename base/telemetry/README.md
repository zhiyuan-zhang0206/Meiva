# Telemetry primitives

`base/telemetry/` names the structured events a process writes and the process facts metered usage
is stamped with. Nothing here exports anything off the machine: an event is one line of the
process's own log ([logging](../log/docs/log.md)).

## Events

`emit(category, event_name, *, level="info", agent_id=None, source="system",
target_agent_id=None, attributes=None)` writes one log record through `base.log`. The record's
message is the event name followed by its fields as one JSON object; its `extra` carries `event`,
`event_category`, `event_source` and `event_attributes`, plus `agent_id` and `target_agent_id`
when given (otherwise the record keeps the process's own `agent_id` binding), so the file sink serializes them with the rest of the
record. An unknown `category` or `level`, or an empty name, raises `ValueError`: a call site states
what it writes. There is no registry, queue, worker or exporter, so an event costs one logging
call and nothing is lost when the process exits.

`report_sink_failure(sink, exc)` logs the first failure of a best-effort side path and every
fiftieth after it, with the traceback, so a broken path is visible without flooding the log.

## Process facts

`bind_process_clock(now)` binds the clock a process stamps metered usage with, and `process_now()`
reads it; reading an unbound clock raises rather than consulting the host clock a second time.
`bind_process_clock_if_unbound(now)` binds only when nothing has (an SDK import inside a process
that already chose its clock). `bind_process_agent(agent_id)` and `ambient_agent_id()` name the
agent an exec child runs for, which the usage ledger attributes a row to. Both facts live in
`process_state`, which a test fixture sets and restores.

## Service logging

`process_logging.init_gateway_process(name, *, machine_reader, image, home)` opens a long-running
service's sinks (`base.log.process.start_process_logging`) and writes its `service_started` line.

## Tests

`tests/capture/event_capture.py` provides `capturing_events()` and the `emitted_events` fixture:
a loguru sink that keeps every `emit()` record of the block as a `CapturedEvent`.
